/* ══════════════════════════════════════════════════════════
   P2P 快速直传 — 前端逻辑
   ══════════════════════════════════════════════════════════ */

(function() {
  'use strict';

  // ─── 状态 ─────────────────────────────────────────────
  var state = {
    roomId: null,
    role: null,          // 'sender' | 'receiver'
    ws: null,
    peerConn: null,
    dataChannel: null,
    file: null,
    fileMeta: null,
    chunks: [],
    chunkSize: 262144,    // 256KB（浏览器DataChannel消息大小限制通常≤256KB）
    chunksSent: 0,
    chunksTotal: 0,
    chunksReceived: 0,
    transferActive: false,
    cancelled: false,
    receiverReady: false,
    senderReady: false,
    bytesSent: 0,
    bytesReceived: 0,
    fileSize: 0,
    speedSamples: [],
    progressTimer: null,
    startTime: 0,
    onChunk: null,
    receivedBuffers: [],
    _assembled: false,
  };

  var _assembleLock = false; // 防止重复组装文件

  // ICE/STUN 配置
  var iceConfig = {
    iceServers: [
      { urls: 'stun:stun.l.google.com:19302' },
      { urls: 'stun:stun1.l.google.com:19302' },
    ]
  };

  // ─── DOM 快捷访问 ────────────────────────────────────
  function $(id) { return document.getElementById(id); }

  // ─── 工具函数（复用 app.js 全局函数） ────────────────
  var toast = window.toast || window.u || function(msg) { console.log('[toast]', msg); };
  var switchPage = window.switchPage || window.p || function(id) {
    document.querySelectorAll('.page').forEach(function(el) { el.classList.remove('active'); });
    var page = $(id);
    if (page) page.classList.add('active');
  };
  // 安全网：WebRTC 连接失败期间阻止返回主页
  var _safeSwitchPage = function(id) {
    if (id === 'main-page' && _tryingConnection) {
      console.log('[P2P] 阻止返回主页：正在尝试建立连接');
      return;
    }
    switchPage(id);
  };
  var formatSize = window.formatSize || window.n || function(bytes) {
    if (!bytes || bytes === 0) return '0 B';
    var units = ['B', 'KB', 'MB', 'GB', 'TB'];
    var i = Math.floor(Math.log(bytes) / Math.log(1024));
    return (bytes / Math.pow(1024, i)).toFixed(i > 0 ? 1 : 0) + ' ' + units[i];
  };
  var formatTime = window.formatTime || window.i || function(sec) {
    if (sec <= 0) return '0s';
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    var parts = [];
    if (h > 0) parts.push(h + 'h');
    if (m > 0) parts.push(m + 'm');
    parts.push(s + 's');
    return parts.join(' ');
  };
  var toastFn = window.toast || window.u || function(msg, type) {
    if (window.u) window.u(msg, type);
    else console.log('[' + type + ']', msg);
  };

  // ─── 重置状态 ────────────────────────────────────────
  function resetState() {
    cleanup();
    state.roomId = null;
    state.role = null;
    state.file = null;
    state.fileMeta = null;
    state.chunks = [];
    state.chunksSent = 0;
    state.chunksTotal = 0;
    state.chunksReceived = 0;
    state.transferActive = false;
    state.cancelled = false;
    state.receiverReady = false;
    state.senderReady = false;
    state.peerOnline = false;
    state.bytesSent = 0;
    state.bytesReceived = 0;
    state.fileSize = 0;
    state.speedSamples = [];
    state.receivedBuffers = [];
    state.startTime = 0;
    state._assembled = false;
    _assembleLock = false;
    if (state.progressTimer) {
      clearInterval(state.progressTimer);
      state.progressTimer = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.exitTimer) {
      clearTimeout(state.exitTimer);
      state.exitTimer = null;
    }
    // 清除重连定时器和计数器
    if (_reconnectTimer) { clearTimeout(_reconnectTimer); _reconnectTimer = null; }
    _reconnectAttempts = 0;
    // 重置发送方/接收方按钮 UI（解决第二次直传按钮卡在"连接中..."的 bug）
    var startBtn = $('p2p-start-btn');
    if (startBtn) {
      startBtn.disabled = false;
      startBtn.textContent = '🚀 开始传输';
    }
    var readyBtn = $('p2p-ready-btn');
    if (readyBtn) {
      readyBtn.disabled = false;
      readyBtn.textContent = '✅ 准备好';
    }
    var cancelBtn = $('p2p-cancel-btn');
    if (cancelBtn) {
      cancelBtn.textContent = '✕ 取消传输';
    }
    _pendingCandidates = [];
    _useRelay = false;
  }

  function cleanup() {
    if (state.dataChannel) {
      try { state.dataChannel.close(); } catch(e) {}
      state.dataChannel = null;
    }
    if (state.peerConn) {
      try { state.peerConn.close(); } catch(e) {}
      state.peerConn = null;
    }
    if (state.ws) {
      try { state.ws.close(); } catch(e) {}
      state.ws = null;
    }
  }

  // ─── 自动重连（WS 断开后指数退避重试） ──────────────
  var _reconnectTimer = null;
  var _reconnectAttempts = 0;
  var _reconnectMax = 3;

  function scheduleReconnect(roomId, role) {
    if (_reconnectAttempts >= _reconnectMax) {
      setStatus('重连失败，请刷新页面', 'error');
      toastFn('重连失败，请刷新页面', 'err');
      return;
    }
    _reconnectAttempts++;
    // 快速重连：抖动通常极短，首轮 200ms 内重试
    var delays = [200, 500, 1000];
    var delay = _reconnectAttempts <= 3 ? delays[_reconnectAttempts - 1] : 2000;
    setStatus('连接断开，' + (delay / 1000) + 's 后自动重连...');
    console.log('[P2P] ' + _reconnectAttempts + '/' + _reconnectMax + ' 重连尝试，延时 ' + delay + 'ms');
    _reconnectTimer = setTimeout(function() {
      connectWS(roomId, role).then(function() {
        _reconnectAttempts = 0;
        console.log('[P2P] 重连成功');
        setStatus('已重新连接');
        toastFn('连接已恢复', 'success');
        // 重连成功后恢复 UI 状态
        restoreRoomUI(roomId, role);
      }).catch(function(err) {
        console.log('[P2P] 重连失败:', err);
        scheduleReconnect(roomId, role);
      });
    }, delay);
  }

  function restoreRoomUI(roomId, role) {
    queryRoom(roomId).then(function(room) {
      if (!room || !room.ok) return;
      if (role === 'sender') {
        if (room.has_receiver) {
          setStatus('对方已加入交换空间');
          if (room.receiver_ready) {
            state.receiverReady = true;
            setStatus('接收方已准备好，可以开始传输');
            showSection('start');
          } else {
            setWaitingText('对方已加入，等待对方点击"准备好"...');
          }
        }
      } else if (role === 'receiver') {
        if (room.has_sender) {
          setStatus('发送方已加入交换空间');
          setWaitingText('发送方已加入，请点击"准备好"以开始传输');
          showSection('ready');
        }
      }
    }).catch(function() {});
  }

  // ─── 更新状态 UI ─────────────────────────────────────
  function setStatus(msg, type) {
    var el = $('p2p-status-msg');
    if (el) {
      el.textContent = msg;
      el.style.color = type === 'error' ? 'var(--red)' : type === 'success' ? 'var(--green)' : 'var(--accent)';
    }
  }

  function setWaitingText(text) {
    var el = $('p2p-waiting-text');
    if (el) el.textContent = text;
  }

  function showSection(id) {
    $('p2p-waiting-section').style.display = id === 'waiting' ? '' : 'none';
    $('p2p-ready-section').style.display = id === 'ready' ? '' : 'none';
    $('p2p-start-section').style.display = id === 'start' ? '' : 'none';
    $('p2p-progress-section').style.display = id === 'progress' ? '' : 'none';
  }

  function showFileInfo(name, size) {
    var info = $('p2p-file-info');
    if (info) {
      info.style.display = '';
      $('p2p-file-name').textContent = name || '未知文件';
      $('p2p-file-size').textContent = formatSize(size || 0);
    }
  }

  // ─── 创建房间（发送方） ──────────────────────────────
  async function createRoom(file) {
    try {
      var resp = await fetch('/api/p2p/create', { method: 'POST' });
      var data = await resp.json();
      if (!data.ok) { toastFn('创建直传房间失败', 'err'); return null; }
      return data.key;
    } catch(e) {
      toastFn('创建失败: ' + e.message, 'err');
      return null;
    }
  }

  // ─── 查询房间状态 ────────────────────────────────────
  async function queryRoom(roomId) {
    try {
      var resp = await fetch('/api/p2p/room/' + roomId);
      return await resp.json();
    } catch(e) {
      return null;
    }
  }

  // ─── 打开 WebSocket 连接 ────────────────────────────
  function connectWS(roomId, role) {
    return new Promise(function(resolve, reject) {
      var protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      var wsUrl = protocol + '//' + window.location.host + '/api/p2p/ws/' + roomId;
      var ws = new WebSocket(wsUrl);
      ws.binaryType = 'arraybuffer'; // 二进制帧 → ArrayBuffer
      var resolved = false;

      ws.onopen = function() {
        ws.send(JSON.stringify({ type: 'join', role: role }));
      };

      ws.onmessage = function(evt) {
        try {
          // 二进制帧 → relay-chunk（原始数据）
          if (typeof evt.data === 'object' || evt.data instanceof ArrayBuffer) {
            console.log('[P2P] rcvd blob/arraybuffer', typeof evt.data, evt.data instanceof Blob ? 'Blob' : evt.data instanceof ArrayBuffer ? 'AB' : 'other');
            // Blob → ArrayBuffer 转换（某些浏览器 binaryType 失效时降级）
            if (evt.data instanceof Blob) {
              var reader = new FileReader();
              reader.onload = function() { handleRelayChunk(reader.result); };
              reader.readAsArrayBuffer(evt.data);
              return;
            }
            handleRelayChunk(evt.data);
            return;
          }
          var msg = JSON.parse(evt.data);
          if (msg.type === 'joined') {
            state.role = msg.role;
            state.ws = ws;
            // 服务器在 joined 响应中携带对方在线状态
            state.peerOnline = msg.peer_online === true;
            // ★ 重连成功后，如果之前因 WS 断开导致 relay 未启动，现在补启动
            if (_useRelay && state.role === 'sender' && state.file && !state.transferActive) {
              console.log('[P2P] WS 重连后恢复中继传输');
              startSendingFileViaRelay();
            }
            if (!resolved) { resolved = true; resolve(ws); }
          } else if (msg.type === 'error') {
            if (!resolved) { resolved = true; reject(new Error(msg.message)); }
          } else {
            handleWSMessage(msg);
          }
        } catch(e) {
          console.error('[P2P] WS parse error:', e);
        }
      };

      ws.onerror = function() {
        if (!resolved) { resolved = true; reject(new Error('WebSocket 连接失败')); }
      };

      ws.onclose = function() {
        if (!resolved) { resolved = true; reject(new Error('WebSocket 连接关闭')); return; }
        // 已取消或已退出时不重连
        if (state.cancelled) return;
        // 传输完成 resetState 后 roomId 已清空，不重连
        if (!state.roomId) return;
        // 已建立连接后断开 → 清理 WebRTC 状态并自动重连
        console.log('[P2P] WS 断开，触发自动重连');
        _webRTCBusy = false;
        if (state.peerConn) { try { state.peerConn.close(); } catch(e) {} state.peerConn = null; }
        if (state.dataChannel) {
          state.dataChannel.onclose = null; // 阻止 relay 中误报 toast
          try { state.dataChannel.close(); } catch(e) {}
          state.dataChannel = null;
        }
        scheduleReconnect(roomId, role);
      };

      // 超时
      setTimeout(function() {
        if (!resolved) { resolved = true; reject(new Error('连接超时')); }
      }, 10000);
    });
  }

  // ─── WebSocket 消息处理 ──────────────────────────────
  function handleWSMessage(msg) {
    switch (msg.type) {
      case 'peer-joined':
        // 对方已重新在线（从断开恢复），清除断开标记
        state.cancelled = false;
        setStatus('对方已加入交换空间');
        if (state.role === 'sender') {
          setWaitingText('对方已加入，等待对方点击"准备好"...');
          showSection('waiting');
        } else if (state.role === 'receiver') {
          setWaitingText('发送方已加入，请点击"准备好"以开始传输');
          showSection('ready');
        }
        break;

      case 'peer-disconnected':
        // 对方临时断开（切后台等），不取消传输、不清理 WS
        setStatus('对方已离线，正在等待重连...', 'error');
        if (state.role === 'sender') {
          setWaitingText('接收方已断开连接，等待重连...');
        } else if (state.role === 'receiver') {
          setWaitingText('发送方已断开连接，等待重连...');
        }
        break;

      case 'receiver-left':
        // 接收方主动取消/退出，发送方回到等待加入状态
        if (state.role === 'sender') {
          state.receiverReady = false;
          setStatus('对方已离开，等待新接收方加入...');
          setWaitingText('对方已离开，请将密钥发送给对方，等待对方加入...');
          showSection('waiting');
        }
        break;

      case 'peer-ready':
        state.receiverReady = true;
        setStatus('接收方已准备好，可以开始传输');
        if (state.role === 'sender') {
          showSection('start');
        }
        break;

      case 'offer':
        if (state.role === 'receiver') {
          handleOffer(msg.sdp);
        }
        break;

      case 'answer':
        if (state.role === 'sender') {
          handleAnswer(msg.sdp);
        }
        break;

      case 'candidate':
        handleCandidate(msg.candidate);
        break;

      case 'file-meta':
        state.fileMeta = { name: msg.name, size: msg.size, mime: msg.mime, totalChunks: msg.totalChunks };
        state.fileSize = msg.size;
        state.chunksTotal = msg.totalChunks;
        state.chunksReceived = 0;
        // ★ 不重置 bytesReceived — 二进制分块可能先于 file-meta 到达
        if (!state.receivedBuffers || state.receivedBuffers.length !== msg.totalChunks) {
          state.receivedBuffers = new Array(msg.totalChunks);
        }
        state.startTime = Date.now();
        showFileInfo(msg.name, msg.size);
        showSection('progress');
        setStatus('正在接收文件...', 'success');
        if (state.progressTimer) clearInterval(state.progressTimer);
        state.progressTimer = setInterval(updateProgress, 200);
        break;

      case 'transfer-done':
        // 仅接收方在真正收完所有分块后才组装文件
        // 发送方收到此消息时不应下载文件（文件就在本地）
        if (state.role === 'receiver' && state.chunksReceived >= state.chunksTotal && !_assembleLock) {
          assembleFile();
        }
        // 无论哪一方，更新最终状态
        state.transferActive = false;
        clearInterval(state.progressTimer);
        // 显示传输完成，2秒后自动退出直传空间
        setStatus('传输完成!', 'success');
        $('p2p-progress-fill').style.width = '100%';
        $('p2p-percent').textContent = '100%';
        // 清除之前残留的退出定时器（防止快速开始新任务时旧定时器干扰）
        if (state.exitTimer) { clearTimeout(state.exitTimer); state.exitTimer = null; }
        state.exitTimer = setTimeout(function() {
          state.exitTimer = null;
          toastFn('传输完成，已退出直传空间', 'success');
          // 清理房间（发送取消信号清理服务端房间）
          if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            try { state.ws.send(JSON.stringify({ type: 'cancel', reason: '传输完成' })); } catch(e) {}
          }
          resetState();
          $('p2p-cancel-btn').textContent = '✕ 取消传输';
          $('p2p-enter-section').style.display = '';
          $('p2p-session-section').style.display = 'none';
          _safeSwitchPage('main-page');
        }, 2000);
        break;

      case 'peer-cancelled':
        toastFn(msg.reason || '对方已取消传输', 'err');
        setStatus(msg.reason || '对方已取消传输', 'error');
        state.cancelled = true;
        // 清除可能的自动重连
        if (_reconnectTimer) { clearTimeout(_reconnectTimer); _reconnectTimer = null; }
        _reconnectAttempts = 0;
        cleanup();
        // 不自动退出，留在直传页面让用户决定
        if (state.role === 'sender') {
          state.receiverReady = false;
          showSection('waiting');
          setWaitingText('对方已离开，请重新分享密钥或等待新接收方加入');
          setStatus('等待新接收方加入...');
        } else {
          showSection('waiting');
          setWaitingText('发送方已离开');
        }
        $('p2p-cancel-btn').textContent = '✕ 关闭';
        break;

      case 'relay-ready':
        // 发送方切换到 WS 中继模式
        _useRelay = true;
        setStatus('发送方正在通过服务器中继传输...', 'success');
        break;

      case 'relay-chunk':
        // WS 中继数据块
        if (state.role === 'receiver') {
          handleRelayChunk(msg);
        }
        break;

      case 'relay-done':
        // WS 中继传输完成
        if (state.role === 'sender') {
          // 接收方已全部接收 → 发送方完成退出
          state.transferActive = false;
          clearInterval(state.progressTimer);
          $('p2p-progress-fill').style.width = '100%';
          $('p2p-percent').textContent = '100%';
          setStatus('传输完成!', 'success');
          if (state.exitTimer) { clearTimeout(state.exitTimer); state.exitTimer = null; }
          state.exitTimer = setTimeout(function() {
            state.exitTimer = null;
            toastFn('传输完成，已退出直传空间', 'success');
            if (state.ws && state.ws.readyState === WebSocket.OPEN) {
              try { state.ws.send(JSON.stringify({ type: 'cancel', reason: '传输完成' })); } catch(e) {}
            }
            _tryingConnection = false; _useRelay = false;
            resetState();
            $('p2p-cancel-btn').textContent = '✕ 取消传输';
            $('p2p-enter-section').style.display = '';
            $('p2p-session-section').style.display = 'none';
            _safeSwitchPage('main-page');
          }, 3000);
        } else if (state.role === 'receiver') {
          // 接收方：发送方主动发送 relay-done（所有分块已发出）
          // 即使接收方未完成也标记，等待 handleRelayChunk 单独处理完成
          if (state.chunksReceived >= state.chunksTotal && state.chunksTotal > 0) {
            // 已全部接收 → 正常完成
            setStatus('接收完成!', 'success');
          }
        }
        break;

      case 'pong':
        break;
    }
  }

  var _cachedIceConfig = null;

  async function fetchIceConfig() {
    if (_cachedIceConfig) return _cachedIceConfig;
    try {
      var resp = await fetch('/api/p2p/turn-config');
      var data = await resp.json();
      if (data && data.iceServers && data.iceServers.length > 0) {
        _cachedIceConfig = { iceServers: data.iceServers };
        return _cachedIceConfig;
      }
    } catch(e) {
      console.warn('[P2P] Failed to fetch TURN config:', e);
    }
    var fallback = {
      iceServers: [
        { urls: 'stun:stun.l.google.com:19302' },
        { urls: 'stun:stun1.l.google.com:19302' },
      ]
    };
    _cachedIceConfig = fallback;
    return fallback;
  }

  // ─── WebRTC: 创建 PeerConnection ────────────────────
  function createPeerConnection() {
    var pc = new RTCPeerConnection(iceConfig);
    state.peerConn = pc;

    pc.onicecandidate = function(evt) {
      if (evt.candidate && state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: 'candidate', candidate: evt.candidate }));
      }
    };

    pc.onconnectionstatechange = function() {
      if (pc.connectionState === 'disconnected' || pc.connectionState === 'failed') {
        if (state.transferActive) {
          toastFn('连接中断', 'err');
          setStatus('连接中断', 'error');
        }
      }
    };

    return pc;
  }

  // ─── WebRTC: 发送方创建 Offer ────────────────────────
  var _webRTCBusy = false;
  var _clearWebRTCTimeout = null;
  var _clearICETimeout = null;
  var _tryingConnection = false; // 正在尝试建立连接，禁止自动退出
  var _useRelay = false; // WS 中继模式（WebRTC 穿透失败时启用）

  // 切换到 WS 中继模式的公共函数
  function triggerRelayFallback() {
    // 防止重复触发
    if (_useRelay) return;
    // 只有 P2P 已成功连接（dataChannel open）时才阻止中继回退
    if (state.dataChannel && state.dataChannel.readyState === 'open') return;
    console.warn('[P2P] 触发 WS 中继模式, role=' + state.role + ' wsOpen=' + (state.ws ? state.ws.readyState : 'null') + ' fileSize=' + (state.file ? state.file.size : 'null'));
    // ★ 先设 _useRelay = true，确保后续异步 onclose 回调不会误报 toast
    _useRelay = true;
    // 清除其他超时定时器
    if (_clearWebRTCTimeout) { _clearWebRTCTimeout(); _clearWebRTCTimeout = null; }
    if (_clearICETimeout) { clearTimeout(_clearICETimeout); _clearICETimeout = null; }
    if (state.peerConn) { try { state.peerConn.close(); } catch(e) {} state.peerConn = null; }
    // ★ 先清空 onclose 回调再关闭，彻底阻止"数据通道关闭" toast
    if (state.dataChannel) {
      state.dataChannel.onclose = null;
      try { state.dataChannel.close(); } catch(e) {}
      state.dataChannel = null;
    }
    _webRTCBusy = false;
    _tryingConnection = false;
    if (state.role === 'sender' && state.ws && state.ws.readyState === WebSocket.OPEN) {
      setStatus('P2P 直连不可用，通过服务器中继传输...', 'success');
      toastFn('正在通过服务器中继传输', 'ok');
      state.ws.send(JSON.stringify({ type: 'relay-ready' }));
      startSendingFileViaRelay();
    } else if (state.role === 'receiver') {
      setStatus('等待发送方通过中继传输...', 'success');
    }
  }

  async function startWebRTC() {
    // 防止并发调用
    if (_webRTCBusy) {
      console.warn('[P2P] WebRTC 已在进行中，跳过');
      return;
    }
    _webRTCBusy = true;
    _tryingConnection = true;
    console.log('[P2P] startWebRTC 开始');

    // 全局 8 秒超时兜底
    var timeoutId = setTimeout(function() {
      triggerRelayFallback();
    }, 8000);
    _clearWebRTCTimeout = function() { clearTimeout(timeoutId); _clearWebRTCTimeout = null; };

    try {
      // 前置清理
      if (state.peerConn) { try { state.peerConn.close(); } catch(e) {} state.peerConn = null; }
      if (state.dataChannel) { try { state.dataChannel.close(); } catch(e) {} state.dataChannel = null; }

      // 第二次传输时 Safari 的 RTCPeerConnection 可能复用上一次的 ICE Agent 导致挂起
      // 方案：重建 iceConfig 对象（避免引用旧 agent）+ 延时确保旧连接完全释放
      var iceConfig = await fetchIceConfig();
      iceConfig = JSON.parse(JSON.stringify(iceConfig));
      await new Promise(function(resolve) { setTimeout(resolve, 500); });

      var pc = new RTCPeerConnection(iceConfig);
      state.peerConn = pc;
      var dc = pc.createDataChannel('filetransfer', { ordered: true });
      state.dataChannel = dc;
      setupDataChannel(dc);

      pc.onicecandidate = function(evt) {
        if (evt.candidate && state.ws && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ type: 'candidate', candidate: evt.candidate }));
        }
      };
      pc.onconnectionstatechange = function() {
        if (pc.connectionState === 'disconnected' || pc.connectionState === 'failed') {
          if (state.transferActive) {
            toastFn('连接中断', 'err');
            setStatus('连接中断', 'error');
          }
        }
      };

      var offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: 'offer', sdp: offer }));
      } else {
        throw new Error('WebSocket 已断开');
      }

      // createOffer + setLocalDescription 成功，等待 DataChannel 打开
      // 并等待接收方的 IceCandidate 交换完成
      // 超时由外层 8s 定时器处理

    } catch(e) {
      if (_clearWebRTCTimeout) _clearWebRTCTimeout();
      _webRTCBusy = false;
      _tryingConnection = false;
      toastFn('WebRTC 初始化失败: ' + e.message, 'err');
      showSection('start');
      $('p2p-start-btn').disabled = false;
      $('p2p-start-btn').textContent = '🚀 开始传输';
      if (state.peerConn) { try { state.peerConn.close(); } catch(e) {} state.peerConn = null; }
      state.dataChannel = null;
    }
  }

  // ─── WebRTC: 接收方处理 Offer ────────────────────────
  async function handleOffer(sdp) {
    try {
      // 前置清理：确保上一次的 PeerConnection 完全关闭
      if (state.peerConn) { try { state.peerConn.close(); } catch(e) {} state.peerConn = null; }
      if (state.dataChannel) { try { state.dataChannel.close(); } catch(e) {} state.dataChannel = null; }

      var iceConfig = await fetchIceConfig();
      iceConfig = JSON.parse(JSON.stringify(iceConfig));
      var pc = new RTCPeerConnection(iceConfig);
      state.peerConn = pc;

      pc.onicecandidate = function(evt) {
        if (evt.candidate && state.ws && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ type: 'candidate', candidate: evt.candidate }));
        }
      };
      pc.onconnectionstatechange = function() {
        if (pc.connectionState === 'disconnected' || pc.connectionState === 'failed') {
          if (state.transferActive) {
            toastFn('连接中断', 'err');
            setStatus('连接中断', 'error');
          }
        }
      };

      pc.ondatachannel = function(evt) {
        state.dataChannel = evt.channel;
        setupDataChannel(evt.channel);
      };

      await pc.setRemoteDescription(new RTCSessionDescription(sdp));
      // 刷新缓存的 ICE candidate
      _flushPendingCandidates();
      // createAnswer 设置超时（15s 防止浏览器停止响应）
      var answer = await Promise.race([
        pc.createAnswer(),
        new Promise(function(_, reject) {
          setTimeout(function() { reject(new Error('创建 Answer 超时')); }, 15000);
        })
      ]);
      await pc.setLocalDescription(answer);
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: 'answer', sdp: answer }));
      }
    } catch(e) {
      toastFn('处理 Offer 失败: ' + e.message, 'err');
    }
  }

  // ─── WebRTC: 发送方处理 Answer ───────────────────────
  async function handleAnswer(sdp) {
    try {
      await state.peerConn.setRemoteDescription(new RTCSessionDescription(sdp));
      // 刷新缓存的 ICE candidate
      _flushPendingCandidates();
    } catch(e) {
      toastFn('处理 Answer 失败: ' + e.message, 'err');
    }
  }

  // ─── 待处理 ICE Candidate 缓冲区 ─────────────────────
  var _pendingCandidates = [];

  function _flushPendingCandidates() {
    if (!state.peerConn) return;
    var list = _pendingCandidates.slice();
    _pendingCandidates = [];
    for (var i = 0; i < list.length; i++) {
      try {
        state.peerConn.addIceCandidate(new RTCIceCandidate(list[i]));
      } catch(e) { /* 忽略单个 candidate 添加失败 */ }
    }
  }

  // ─── WebRTC: 处理 ICE Candidate ──────────────────────
  async function handleCandidate(candidate) {
    if (!state.peerConn) return;
    // 如果还未设置远端描述，缓存 candidate（等 setRemoteDescription 后重放）
    if (!state.peerConn.remoteDescription) {
      _pendingCandidates.push(candidate);
      return;
    }
    try {
      await state.peerConn.addIceCandidate(new RTCIceCandidate(candidate));
    } catch(e) {
      // 忽略常见错误
    }
  }

  // ─── DataChannel 设置 ────────────────────────────────
  function setupDataChannel(dc) {
    dc.binaryType = 'arraybuffer';

    dc.onopen = function() {
      // WebRTC 连接成功，清除全局超时和 ICE 超时
      if (typeof _clearWebRTCTimeout === 'function') _clearWebRTCTimeout();
      if (_clearICETimeout) { clearTimeout(_clearICETimeout); _clearICETimeout = null; }
      _webRTCBusy = false;
      _tryingConnection = false;
      if (state.role === 'sender') {
        setStatus('P2P 连接已建立，开始传输...', 'success');
        startSendingFile();
      } else {
        setStatus('P2P 连接已建立，等待接收...', 'success');
      }
    };

    dc.onclose = function() {
      console.log('[P2P] dc.onclose transferActive=' + state.transferActive + ' _useRelay=' + _useRelay + ' _trying=' + _tryingConnection);
      // relay 模式下 dataChannel 关闭是预期的（WebRTC 超时后切中继），不弹错误 toast
      if (state.transferActive && !_useRelay) {
        toastFn('数据通道关闭', 'err');
      }
    };

    dc.onmessage = function(evt) {
      if (state.role === 'receiver') {
        handleChunk(evt.data);
      }
    };

    dc.onerror = function(evt) {
      if (state.transferActive) {
        toastFn('数据通道错误', 'err');
      }
    };
  }

  // ─── 发送方: 分块发送文件 ────────────────────────────
  function startSendingFile() {
    if (!state.file || !state.dataChannel || state.dataChannel.readyState !== 'open') {
      toastFn('无法开始传输', 'err');
      return;
    }

    state.transferActive = true;
    state.chunksSent = 0;
    state.bytesSent = 0;
    state.startTime = Date.now();

    var file = state.file;
    if (!file || typeof file.size !== 'number' || file.size <= 0) {
      toastFn('文件信息异常，请重新选择文件', 'err');
      return;
    }
    var size = file.size;
    var chunkSize = state.chunkSize;
    var totalChunks = Math.ceil(size / chunkSize);
    state.chunksTotal = totalChunks;
    state.fileSize = size;

    // 发送文件元信息
    state.ws.send(JSON.stringify({
      type: 'file-meta',
      name: file.name,
      size: size,
      mime: file.type || 'application/octet-stream',
      totalChunks: totalChunks
    }));

    showSection('progress');
    $('p2p-size-info').textContent = formatSize(size) + ' · ' + totalChunks + ' 分块';

    // 开始进度更新
    if (state.progressTimer) clearInterval(state.progressTimer);
    state.progressTimer = setInterval(updateProgress, 200);

    // 逐块发送
    sendNextChunk(file, 0, totalChunks, chunkSize);
  }

  function sendNextChunk(file, index, total, chunkSize) {
    if (state.cancelled || !state.dataChannel) return;

    if (state.dataChannel.readyState !== 'open') {
      // DataChannel 未就绪，100ms 后重试
      setTimeout(function() { sendNextChunk(file, index, total, chunkSize); }, 100);
      return;
    }

    if (index >= total) {
      // 全部发送完成
      state.transferActive = false;
      try { state.ws.send(JSON.stringify({ type: 'transfer-done' })); } catch(e) {}
      clearInterval(state.progressTimer);
      return;
    }

    // 流控：检查发送缓冲，避免积压过多
    if (state.dataChannel.bufferedAmount > 2097152) { // 2MB 缓冲上限
      setTimeout(function() { sendNextChunk(file, index, total, chunkSize); }, 50);
      return;
    }

    var start = index * chunkSize;
    var end = Math.min(start + chunkSize, file.size);
    file.slice(start, end).arrayBuffer().then(function(buffer) {
      if (state.cancelled) return;
      try {
        state.dataChannel.send(buffer);
      } catch(sendErr) {
        console.error('[P2P] DataChannel 发送失败:', sendErr);
        // Safari 等浏览器可能在 DataChannel 刚打开时 send() 报错，重试一次
        if (!state.cancelled && !sendErr.toString().includes('InvalidState')) {
          setTimeout(function() { sendNextChunk(file, index, total, chunkSize); }, 200);
          return;
        }
        toastFn('数据通道写入异常: ' + sendErr.message, 'err');
        state.cancelled = true;
        return;
      }
      state.chunksSent = index + 1;
      state.bytesSent += buffer.byteLength;
      // 继续发送下一块
      sendNextChunk(file, index + 1, total, chunkSize);
    }).catch(function(e) {
      console.error('[P2P] 读取分块失败:', e);
      // Safari 的智能防跟踪(ITP)可能阻止 File API 访问，提示用户
      if (e.toString().includes('Security') || e.toString().includes('storage')) {
        toastFn('浏览器防跟踪限制了文件读取，请尝试关闭防跟踪或使用 Chrome', 'err');
      } else {
        toastFn('读取分块失败: ' + (e.message || e), 'err');
      }
      state.cancelled = true;
    });
  }

  // ─── WS 中继模式: 发送方通过 WS 发送分块 ───────────
  function startSendingFileViaRelay() {
    console.log('[P2P] startSendingFileViaRelay, file=' + (state.file ? state.file.size : 'null') + ' ws=' + (state.ws ? state.ws.readyState : 'null'));
    if (!state.file || !state.ws || state.ws.readyState !== WebSocket.OPEN) {
      console.error('[P2P] relay abort: file=' + !!state.file + ' ws=' + !!state.ws + ' wsState=' + (state.ws ? state.ws.readyState : 'null'));
      toastFn('WS 中继不可用', 'err');
      return;
    }
    state.transferActive = true;
    state.chunksSent = 0;
    state.bytesSent = 0;
    state.startTime = Date.now();

    var file = state.file;
    // 中继分块 1MB，减少 WS 消息数
    var chunkSize = Math.min(state.chunkSize, 1048576);
    var totalChunks = Math.ceil(file.size / chunkSize);
    state.chunksTotal = totalChunks;
    state.fileSize = file.size;

    // 发送文件元信息（WS 中继也用 file-meta 通知接收方）
    state.ws.send(JSON.stringify({
      type: 'file-meta',
      name: file.name,
      size: file.size,
      mime: file.type || 'application/octet-stream',
      totalChunks: totalChunks
    }));

    showSection('progress');
    $('p2p-size-info').textContent = formatSize(file.size) + ' · ' + totalChunks + ' 分块(中继)';

    if (state.progressTimer) clearInterval(state.progressTimer);
    state.progressTimer = setInterval(updateProgress, 200);

    sendRelayChunk(file, 0, totalChunks, chunkSize);
  }

  function sendRelayChunk(file, index, total, chunkSize) {
    if (state.cancelled || !state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    if (index >= total) {
      state.transferActive = false;
      try { state.ws.send(JSON.stringify({ type: 'relay-done' })); } catch(e) {}
      clearInterval(state.progressTimer);
      return;
    }
    var start = index * chunkSize;
    var end = Math.min(start + chunkSize, file.size);
    var reader = new FileReader();
    reader.onload = function() {
      if (state.cancelled) return;
      try {
        var raw = new Uint8Array(reader.result);
        var header = new ArrayBuffer(8);
        var dv = new DataView(header);
        dv.setUint32(0, index, true);
        dv.setUint32(4, total, true);
        state.ws.send(new Blob([header, raw]));
      } catch(e) {
        state.cancelled = true; return;
      }
      state.chunksSent = index + 1;
      state.bytesSent += (end - start);
      sendRelayChunk(file, index + 1, total, chunkSize);
    };
    reader.onerror = function() {
      state.cancelled = true;
      toastFn('读取文件失败', 'err');
    };
    reader.readAsArrayBuffer(file.slice(start, end));
  }

  // ─── WS 中继模式: 接收方处理 relay-chunk ────────────
  var _relayProgressTimer = null;
  function handleRelayChunk(data) {
    if (state.cancelled || !_useRelay) return;
    // ★ 二进制 WS 帧：前 8 字节头 + 原始数据
    var dv = new DataView(data);
    var idx = dv.getUint32(0, true);
    var totalChunks = dv.getUint32(4, true);
    // 复制去除 8B 头部的实际数据块（slice 创建副本，避免原 ArrayBuffer 被覆写）
    var chunkData = data.slice(8);
    if (idx === 0) state.startTime = Date.now();
    state.receivedBuffers[idx] = chunkData;
    state.chunksReceived = idx + 1;
    state.chunksTotal = totalChunks;
    state.bytesReceived += chunkData.byteLength;
    updateProgress();
    // 接收方不显示"对方收到"（不在中继模式回传 progress 给发送方）
    if (state.chunksReceived >= state.chunksTotal && state.chunksTotal > 0) {
      state.transferActive = false;
      state.ws.send(JSON.stringify({ type: 'relay-done' }));
      clearInterval(state.progressTimer);
      assembleFile();
    }
  }

  // ─── 接收方: 处理分块 ────────────────────────────────
  function handleChunk(buffer) {
    if (state.cancelled) return;

    var idx = state.chunksReceived;
    // 首块到达时记录开始时间（用于后续速度/剩余时间计算）
    if (idx === 0) {
      state.startTime = Date.now();
    }
    state.receivedBuffers[idx] = buffer;
    state.chunksReceived = idx + 1;
    state.bytesReceived += buffer.byteLength;

    // 更新进度
    updateProgress();

    // 检查是否完成
    if (state.chunksReceived >= state.chunksTotal) {
      state.transferActive = false;
      state.ws.send(JSON.stringify({ type: 'transfer-done' }));
      clearInterval(state.progressTimer);
      assembleFile();
    }
  }

  // ─── 进度更新 ─────────────────────────────────────────
  function updateProgress() {
    var total = Number(state.fileSize) || (Number(state.chunksTotal) * Number(state.chunkSize)) || 1;
    var done = Number(state.role === 'sender' ? state.bytesSent : state.bytesReceived) || 0;
    var pct = Math.min(100, Math.max(0, (done / total) * 100));
    if (!isFinite(pct)) pct = 0;

    $('p2p-progress-fill').style.width = pct.toFixed(1) + '%';
    $('p2p-percent').textContent = pct.toFixed(1) + '%';

    var elapsed = (Date.now() - (state.startTime || Date.now())) / 1000;
    if (elapsed > 0) {
      var speed = done / elapsed;
      if (isFinite(speed) && speed > 0) {
        $('p2p-speed').textContent = formatSize(speed) + '/s';
        var eta = (total - done) / speed;
        $('p2p-eta').textContent = '剩余 ' + formatTime(eta);
      } else {
        $('p2p-speed').textContent = '0 B/s';
        $('p2p-eta').textContent = '—';
      }
    } else {
      $('p2p-speed').textContent = '0 B/s';
      $('p2p-eta').textContent = '—';
    }

    $('p2p-size-info').textContent = formatSize(done) + ' / ' + formatSize(total);
  }

  // ─── 接收方: 组装文件并下载 ──────────────────────────
  var _lastBlobUrl = null;
  var _lastFileName = null;
  function assembleFile() {
    // 防止重复组装（handleChunk 和 WS transfer-done 可能同时触发）
    if (state._assembled || _assembleLock) return;
    _assembleLock = true;
    state._assembled = true;

    var name = state.fileMeta ? state.fileMeta.name : 'received_file';
    var mime = state.fileMeta ? state.fileMeta.mime : 'application/octet-stream';

    // 过滤空块
    var validBuffers = state.receivedBuffers.filter(function(b) { return b != null; });
    var totalLen = validBuffers.reduce(function(sum, b) { return sum + b.byteLength; }, 0);

    var blob = new Blob(validBuffers, { type: mime });
    var url = URL.createObjectURL(blob);
    _lastBlobUrl = url;
    _lastFileName = name;

    // 自动触发浏览器下载（不依赖用户手动点击）
    try {
      var a = document.createElement('a');
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      toastFn('文件「' + name + '」已自动保存', 'success');
    } catch(e) {
      // 某些浏览器（如 iOS Safari）阻止自动下载，尝试直接打开
      try { window.open(url, '_blank'); } catch(e2) {}
      toastFn('文件已就绪', 'success');
    }

    showSection('progress');
    $('p2p-cancel-btn').textContent = '✕ 关闭';
  }

  // ─── 取消传输 ────────────────────────────────────────
  function cancelTransfer() {
    if (state.cancelled) {
      // 已经是取消状态，直接返回主页
      _tryingConnection = false;
      resetState();
      $('p2p-enter-section').style.display = '';
      $('p2p-session-section').style.display = 'none';
      $('p2p-cancel-btn').textContent = '✕ 取消传输';
      _safeSwitchPage('main-page');
      return;
    }

    // 确认提示
    if (!confirm('确定要取消传输吗？')) return;

    state.cancelled = true;
    setStatus('正在取消...');

    // 通过 WS 发送取消消息（服务端会自动转发给另一方并清理房间）
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      try {
        state.ws.send(JSON.stringify({ type: 'cancel', reason: '对方已取消传输' }));
      } catch(e) {}
    }

    // 等待一小段时间让服务端转发取消消息，然后自动退出
    if (state.exitTimer) { clearTimeout(state.exitTimer); state.exitTimer = null; }
    state.exitTimer = setTimeout(function() {
      state.exitTimer = null;
      _tryingConnection = false;
      resetState();
      $('p2p-cancel-btn').textContent = '✕ 取消传输';
      $('p2p-enter-section').style.display = '';
      $('p2p-session-section').style.display = 'none';
      _safeSwitchPage('main-page');
    }, 1000);
  }

  // ─── 发送方: 开始直传流程 ────────────────────────────
  async function startP2PTransfer(file) {
    resetState();
    state.file = file;

    // 重置上传页面的模式切换为默认
    var modeToggle = $('upload-mode-toggle');
    if (modeToggle) {
      modeToggle.querySelectorAll('.vis-opt').forEach(function(b) { b.classList.remove('active'); });
      var publicBtn = modeToggle.querySelector('[data-mode="public"]');
      if (publicBtn) publicBtn.classList.add('active');
    }

    setStatus('正在创建直传空间...');
    setWaitingText('正在创建直传空间...');
    showSection('waiting');

    // 创建房间
    var key = await createRoom(file);
    if (!key) {
      setStatus('创建直传空间失败', 'error');
      return;
    }

    state.roomId = key;

    // 先连接 WS，再显示密钥弹窗（确保连接就绪）
    try {
      await connectWS(key, 'sender');
      setStatus('直传空间已就绪');
      setWaitingText('请将密钥发送给对方...');
    } catch(e) {
      setStatus('连接失败: ' + e.message, 'error');
      toastFn('连接失败: ' + e.message, 'err');
      return;
    }

    // 显示密钥弹窗
    showKeyModal(key);

    setStatus('发送方已就绪，等待对方加入...');
    setWaitingText('请将密钥发送给对方，等待对方加入...');
    showSection('waiting');

    // 轮询检测接收方上线（WS 抖动断开重连后能自动恢复）
    var _pollCount = 0;
    var _pollMax = 300;
    if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }

    function _checkReceiver() {
      if (_pollCount >= _pollMax) { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } return; }
      _pollCount++;
      queryRoom(key).then(function(room) {
        if (!room) {
          if (_pollCount > 5) setStatus('查询失败，请检查网络', 'error');
          return;
        }
        if (!room.ok) {
          setStatus('房间不存在或已过期 (' + (room.error || '') + ')', 'error');
          if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
          return;
        }
        // 更新状态：显示实时房间数据（调试用，后续可移除）
        var debugInfo = 'S=' + (room.has_sender ? 1 : 0) + ' R=' + (room.has_receiver ? 1 : 0) + ' st=' + room.status;
        $('p2p-status-msg').setAttribute('data-room', debugInfo);
        if (room.has_receiver) {
          setStatus('对方已加入交换空间');
          setWaitingText('对方已加入，等待对方点击"准备好"...');
          if (room.receiver_ready) {
            state.receiverReady = true;
            setStatus('接收方已准备好，可以开始传输');
            showSection('start');
          }
          // 对方在线就停止轮询（WS 信令后续通知）
          if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
        } else if (_pollCount === 15) {
          // 约 30 秒后仍未有人加入，给出提示
          setStatus('等待对方加入... (' + key + ')');
          toastFn('对方尚未加入，请确认已将密钥发送给对方', 'err');
        } else if (_pollCount === 60) {
          // 约 2 分钟后仍未有人加入，再次提示
          setStatus('仍在等待对方加入，请确认密钥已分享');
        }
      }).catch(function() {});
    }

    // 立即检查一次
    _checkReceiver();
    // 每 2 秒轮询
    state.pollTimer = setInterval(_checkReceiver, 2000);
  }

  // ─── 显示密钥弹窗 ────────────────────────────────────
  function showKeyModal(key) {
    var modal = $('p2p-key-modal');
    $('p2p-modal-key').textContent = key;

    // 倒计时 24 小时
    var expires = 86400;
    var timer = setInterval(function() {
      expires--;
      if (expires <= 0) {
        clearInterval(timer);
        $('p2p-modal-expires').textContent = '已过期';
      } else {
        $('p2p-modal-expires').textContent = formatTime(expires);
      }
    }, 1000);

    modal.classList.add('active');

    // 复制按钮
    $('p2p-modal-copy-btn').onclick = function() {
      navigator.clipboard.writeText(key).then(function() {
        $('p2p-modal-copy-btn').textContent = '✅ 已复制!';
        setTimeout(function() {
          $('p2p-modal-copy-btn').textContent = '📋 复制密钥';
        }, 2000);
      }).catch(function() {
        toastFn('请手动复制密钥', 'err');
      });
    };

    // 关闭按钮 - 进入直传空间（发送方 WS 已在 startP2PTransfer 中连接）
    $('p2p-modal-close-btn').onclick = function() {
      modal.classList.remove('active');
      clearInterval(timer);
      enterP2PPage(key, 'sender');
    };
  }

  // ─── 进入 P2P 页面 ───────────────────────────────────
  function enterP2PPage(key, role) {
    // 如果是发送方且已有同房间 WS 连接（startP2PTransfer 中已连好），保留 WS
    var preserveWs = (role === 'sender' && state.ws && state.ws.readyState === WebSocket.OPEN && state.roomId === key);
    var savedWs = preserveWs ? state.ws : null;
    var savedPollTimer = preserveWs ? state.pollTimer : null;
    var savedFile = preserveWs ? state.file : null;

    // 重置状态（跳过 WS 关闭，因为需要保留）
    if (preserveWs) {
      // 手动重置除了 WS 以外的状态
      state.roomId = null;
      state.role = null;
      state.file = savedFile; // 保留文件引用，发送方后续直传需要
      state.fileMeta = null;
      state.chunks = [];
      state.chunksSent = 0;
      state.chunksTotal = 0;
      state.chunksReceived = 0;
      state.transferActive = false;
      state.cancelled = false;
      state.receiverReady = false;
      state.senderReady = false;
      state.peerOnline = false;
      state.bytesSent = 0;
      state.bytesReceived = 0;
      state.fileSize = 0;
      state.speedSamples = [];
      state.receivedBuffers = [];
      state.startTime = 0;
      state._assembled = false;
      if (state.progressTimer) { clearInterval(state.progressTimer); state.progressTimer = null; }
      if (state.exitTimer) { clearTimeout(state.exitTimer); state.exitTimer = null; }
      // 保留 WS 和轮询定时器
      state.ws = savedWs;
      state.pollTimer = savedPollTimer;
    } else {
      resetState();
    }

    state.roomId = key;
    state.role = role;

    switchPage('p2p-page');

    // 显示密钥条
    $('p2p-session-key').textContent = key;
    var badge = $('p2p-role-badge');
    badge.textContent = role === 'sender' ? '发送方' : '接收方';
    badge.className = 'p2p-role-badge' + (role === 'receiver' ? ' receiver' : '');

    // 隐藏输入区，显示会话区
    $('p2p-enter-section').style.display = 'none';
    $('p2p-session-section').style.display = '';

    // 重置取消按钮文本和文件信息显示（防止上一会话残留）
    $('p2p-cancel-btn').textContent = '✕ 取消传输';
    var fileInfo = $('p2p-file-info');
    if (fileInfo) fileInfo.style.display = 'none';
    $('p2p-file-name').textContent = '';
    $('p2p-file-size').textContent = '';
    // 重置状态文本
    setStatus('');
    setWaitingText('');

    // 显示文件信息（如果是发送方）
    if (role === 'sender' && state.file) {
      showFileInfo(state.file.name, state.file.size);
      // 在文件信息下方（等待区）显示提示
      setWaitingText('请将密钥发送给对方，等待对方加入...');
    }

    // 复制密钥按钮
    $('p2p-session-copy-btn').onclick = function() {
      navigator.clipboard.writeText(key).then(function() {
        toastFn('密钥已复制', 'ok');
      }).catch(function() {});
    };

    // 如果是接收方连接
    if (role === 'receiver') {
      // 重置"准备好"按钮状态（防止上一会话残留）
      var readyBtn = $('p2p-ready-btn');
      readyBtn.disabled = false;
      readyBtn.textContent = '✅ 准备好';

      setStatus('正在连接交换空间...');
      setWaitingText('正在连接...');
      showSection('waiting');

      // 显示接收方准备按钮（默认隐藏，收到 peer-joined 或确认对方已加入时显示）
      $('p2p-ready-btn').style.display = '';

      // WebSocket 连接的 receive more
      var _pollCount = 0;
      var _pollMax = 300; // 最多轮询 300 次（300*2s=600s=10min）
      if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }

      function _checkPeer() {
        if (_pollCount >= _pollMax) { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } return; }
        _pollCount++;
        queryRoom(key).then(function(room) {
          if (!room) {
            if (_pollCount > 5) setStatus('查询失败，请检查网络', 'error');
            return;
          }
          if (!room.ok) {
            setStatus('房间不存在或已过期 (' + (room.error || '') + ')', 'error');
            setWaitingText('请确认密钥是否正确或重新创建');
            if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
            return;
          }
          if (room.has_sender) {
            // 发送方已在线，显示准备好按钮
            setStatus('发送方已加入交换空间');
            setWaitingText('发送方已加入，请点击"准备好"以开始传输');
            showSection('ready');
            if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
            return;
          }
          // 更新状态：显示实时房间数据（调试用）
          var debugInfo = 'S=' + (room.has_sender ? 1 : 0) + ' R=' + (room.has_receiver ? 1 : 0) + ' st=' + room.status;
          $('p2p-status-msg').setAttribute('data-room', debugInfo);
          if (room.receiver_ready && room.has_sender) {
            state.receiverReady = true;
            setStatus('接收方已准备好，可以开始传输');
            showSection('start');
            if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
          }
        }).catch(function() {});
      }

      connectWS(key, 'receiver').then(function() {
        // 如果服务器告知发送方已在线，立即显示准备好按钮
        if (state.peerOnline) {
          setStatus('发送方已加入交换空间');
          setWaitingText('发送方已加入，请点击"准备好"以开始传输');
          showSection('ready');
          if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
          return;
        }
        setStatus('已加入交换空间，等待对方...');
        setWaitingText('等待发送方加入...');
        showSection('waiting');
        // 立即检查一次
        _checkPeer();
        // 每 2 秒轮询，持续检测发送方上线（WS 抖动断开重连后能自动恢复）
        state.pollTimer = setInterval(_checkPeer, 2000);
      }).catch(function(e) {
        setStatus('连接失败: ' + e.message, 'error');
        toastFn('连接失败: ' + e.message, 'err');
      });
    }
  }

  // ─── 接收方: 准备好 ──────────────────────────────────
  function readyToReceive() {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: 'ready' }));
      setStatus('已准备好，等待发送方开始传输...', 'success');
      $('p2p-ready-btn').disabled = true;
      $('p2p-ready-btn').textContent = '✅ 已准备好';
      showSection('waiting');
      setWaitingText('等待发送方开始传输...');
    }
  }

  // ─── 发送方: 开始传输 ────────────────────────────────
  function startTransfer() {
    if (state.role !== 'sender' || !state.file) {
      toastFn('请先选择文件', 'err');
      return;
    }
    $('p2p-start-btn').disabled = true;
    $('p2p-start-btn').textContent = '⏳ 连接中...';
    showSection('waiting');
    setWaitingText('正在建立 P2P 连接...');
    startWebRTC();
  }

  // ─── 接收方: 验证密钥并进入 ──────────────────────────
  async function verifyKey(key) {
    try {
      var room = await queryRoom(key);
      // 注意：room 可能返回 {ok: false} 或 {ok: true} 或 {error:xxx}
      if (!room || room.error || room.ok === false) {
        toastFn('密钥无效或房间不存在', 'err');
        return false;
      }
      if (room.status === 'cancelled' || room.status === 'completed') {
        toastFn('该传输已结束', 'err');
        return false;
      }
      if (room.has_receiver) {
        toastFn('该房间已有接收方', 'err');
        return false;
      }
      return true;
    } catch(e) {
      toastFn('验证失败: ' + e.message, 'err');
      return false;
    }
  }

  // ─── 初始化事件绑定 ──────────────────────────────────
  function init() {
    // 直传密钥输入 - 进入按钮
    $('p2p-verify-btn').addEventListener('click', async function() {
      var input = $('p2p-key-input');
      var key = input.value.trim();
      if (!key || key.length !== 16) {
        toastFn('请输入有效的16位密钥', 'err');
        return;
      }
      var valid = await verifyKey(key);
      if (valid) {
        enterP2PPage(key, 'receiver');
      }
    });

    // 直传密钥输入 - 回车
    $('p2p-key-input').addEventListener('keydown', function(e) {
      if (e.key === 'Enter') {
        $('p2p-verify-btn').click();
      }
    });

    // 接收方准备好按钮
    $('p2p-ready-btn').addEventListener('click', readyToReceive);

    // 发送方开始传输按钮
    $('p2p-start-btn').addEventListener('click', startTransfer);

    // 取消传输按钮
    $('p2p-cancel-btn').addEventListener('click', cancelTransfer);

    // 返回按钮
    $('p2p-back').addEventListener('click', function() {
      if (state.transferActive) {
        if (!confirm('传输正在进行中，确定要离开吗？')) return;
      }
      if (state.role && !state.cancelled) {
        // 通知对方已离开
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
          try { state.ws.send(JSON.stringify({ type: 'cancel', reason: '对方已离开交换空间' })); } catch(e) {}
        }
      }
      resetState();
      $('p2p-cancel-btn').textContent = '✕ 取消传输';
      $('p2p-enter-section').style.display = '';
      $('p2p-session-section').style.display = 'none';
      // 重置上传页面的模式切换和文件选择（下次直传重新选择）
      var modeToggle = $('upload-mode-toggle');
      if (modeToggle) {
        var publicBtn = modeToggle.querySelector('[data-mode="public"]');
        if (publicBtn) { modeToggle.querySelectorAll('.vis-opt').forEach(function(b) { b.classList.remove('active'); }); publicBtn.classList.add('active'); }
      }
      var fileInput = $('upload-file-input');
      if (fileInput) { fileInput.value = ''; }
      _safeSwitchPage('main-page');
    });

    // 监听上传页面的"开始上传"按钮，拦截直传模式
    var origStartBtn = $('upload-start-btn');
    if (origStartBtn) {
      origStartBtn.addEventListener('click', function() {
        // 检查是否选择了直传模式
        var modeEl = document.querySelector('#upload-mode-toggle .vis-opt.active');
        if (modeEl && modeEl.getAttribute('data-mode') === 'p2p') {
          // 阻止默认上传行为
          setTimeout(function() {
            // 检查是否已进入直传流程（弹窗显示）
            if ($('p2p-key-modal').classList.contains('active')) return;
          }, 100);
        }
      }, true);
    }

    // 监听上传模式切换 - 当切换到直传时更新按钮文本
    var modeBtns = document.querySelectorAll('#upload-mode-toggle .vis-opt');
    for (var i = 0; i < modeBtns.length; i++) {
      modeBtns[i].addEventListener('click', function() {
        var mode = this.getAttribute('data-mode');
        var startBtn = $('upload-start-btn');
        if (startBtn) {
          if (mode === 'p2p') {
            startBtn.textContent = '⚡ 开始直传';
          } else {
            startBtn.textContent = '🚀 开始上传';
          }
        }
      });
    }

    // ─── 页面可见性变化 → 触发 WS 自动重连 ──────────
    document.addEventListener('visibilitychange', function() {
      if (document.hidden) return; // 切后台不处理，仅切回时触发
      if (!state.roomId || !state.role) return;
      // 如果 WS 已断开且无重连进行中，触发自动重连
      var wsOpen = state.ws && state.ws.readyState === WebSocket.OPEN;
      if (!wsOpen && _reconnectAttempts === 0) {
        console.log('[P2P] visibilitychange: 触发 WS 重连');
        scheduleReconnect(state.roomId, state.role);
      }
    });

    console.log('[P2P] 初始化完成');
  }

  // ─── 暴露全局接口 ────────────────────────────────────
  window.p2p = {
    startP2PTransfer: startP2PTransfer,
    enterP2PPage: enterP2PPage,
    resetState: resetState,
    cancelTransfer: cancelTransfer,
  };

  // ══════════════════════════════════════════════════════
  // 拦截上传页面"开始上传"按钮的直传模式
  // ══════════════════════════════════════════════════════
  // 在 app.js 的 upload-start-btn 点击处理中，如果是直传模式，
  // 我们需要阻止原有上传逻辑，转而启动直传流程。
  // 通过 MutationObserver 或 在 DOMContentLoaded 后设置
  // ══════════════════════════════════════════════════════

  // 等待 DOM 和 app.js 加载完成后初始化
  if (document.readyState === 'complete' || document.readyState === 'interactive') {
    setTimeout(init, 1000); // 等 app.js 加载
  } else {
    document.addEventListener('DOMContentLoaded', function() {
      setTimeout(init, 1000);
    });
  }

  // 另外，监听上传按钮的点击，在 app.js 处理后拦截直传模式
  document.addEventListener('click', function(e) {
    var btn = e.target.closest && e.target.closest('#upload-start-btn');
    if (!btn) return;

    var modeEl = document.querySelector('#upload-mode-toggle .vis-opt.active');
    if (!modeEl || modeEl.getAttribute('data-mode') !== 'p2p') return;

    // 阻止默认行为（app.js 的点击处理已经触发，但我们在这里接管）
    e.preventDefault();
    e.stopPropagation();
    e.stopImmediatePropagation();

    // 检查是否有文件
    var fileInput = $('upload-file-input');
    var file = fileInput && fileInput.files && fileInput.files[0];
    var fileName = $('upload-filename-display');
    var displayName = fileName ? fileName.value.trim() : '';

    if (!file && !displayName) {
      toastFn('请先选择文件', 'err');
      return;
    }

    // 使用 File 对象，或用文件名创建一个虚拟文件信息
    if (file) {
      startP2PTransfer(file);
    } else {
      toastFn('请选择文件', 'err');
    }
  }, true);

})();