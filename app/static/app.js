const $ = (id) => document.getElementById(id);

const STATE_TEXT = {
  stopped: "已停止",
  waiting_config: "等待配置",
  logging_in: "登录中",
  running: "运行中",
  error: "异常",
};

async function api(path, body) {
  const opt = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : {};
  const r = await fetch(path, opt);
  return r.json();
}

// ---------- 状态轮询 ----------
async function refreshStatus() {
  try {
    const s = await api("/api/status");
    const badge = $("stateBadge");
    badge.textContent = STATE_TEXT[s.state] || s.state;
    badge.className = "badge " + s.state;
    $("stateText").textContent = (STATE_TEXT[s.state] || s.state) + (s.detail ? ` · ${s.detail}` : "");
    $("lastQuestion").textContent = s.last_question || "-";
    $("lastAction").textContent = s.last_action || "-";
    if (s.tv) $("tvName").textContent = s.tv;
    $("playing").textContent = s.playing
      ? `《${s.playing.title}》 源${s.playing.index}/${s.playing.total} · ${s.playing.source}${s.playing.latency != null ? ` · ${s.playing.latency.toFixed(1)}s` : ""}`
      : "-";
  } catch (e) { /* 忽略瞬时错误 */ }
}

async function refreshLogs() {
  try {
    const { logs } = await api("/api/logs?limit=150");
    const el = $("logs");
    const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 30;
    el.textContent = logs.map((l) => l.msg).join("\n") || "暂无日志";
    if (atBottom) el.scrollTop = el.scrollHeight;
  } catch (e) { /* ignore */ }
}

// ---------- 配置 ----------
async function loadConfig() {
  const cfg = await api("/api/config");
  for (const k of ["mi_user", "mi_pass", "mi_did", "moontv_url", "moontv_user", "moontv_pass", "lan_ip", "poll_interval", "tv_offline_interval"]) {
    if ($(k)) $(k).value = cfg[k] ?? "";
  }
  $("tv_offline_skip").checked = cfg.tv_offline_skip !== 0 && cfg.tv_offline_skip !== "0";
  $("detectedIp").textContent = cfg.detected_lan_ip || "-";
  if (cfg.tv_location) {
    const sel = $("tv_location");
    sel.innerHTML = `<option value="">自动（局域网第一台电视）</option>
      <option value="${cfg.tv_location}" selected>${cfg.tv_name || cfg.tv_location}</option>`;
  }
  if (cfg.mi_did) {
    const sel = $("mi_did");
    sel.innerHTML = `<option value="${cfg.mi_did}" selected>已保存的音箱（重新获取可刷新）</option>`;
  }
}

async function saveConfig() {
  const body = {
    mi_user: $("mi_user").value.trim(),
    mi_pass: $("mi_pass").value,
    mi_did: $("mi_did").value,
    moontv_url: $("moontv_url").value.trim(),
    moontv_user: $("moontv_user").value.trim(),
    moontv_pass: $("moontv_pass").value,
    tv_location: $("tv_location").value,
    tv_name: $("tv_location").selectedOptions[0]?.textContent || "",
    lan_ip: $("lan_ip").value.trim(),
    poll_interval: parseInt($("poll_interval").value) || 3,
    tv_offline_skip: $("tv_offline_skip").checked ? 1 : 0,
    tv_offline_interval: parseInt($("tv_offline_interval").value) || 15,
  };
  $("btnSave").disabled = true;
  $("saveResult").textContent = "保存中…";
  try {
    await api("/api/config", body);
    $("saveResult").textContent = "✅ 已保存，服务已重启";
    refreshStatus();
  } catch (e) {
    $("saveResult").textContent = "❌ 保存失败: " + e;
  } finally {
    $("btnSave").disabled = false;
    setTimeout(() => ($("saveResult").textContent = ""), 4000);
  }
}

// ---------- 小米设备 ----------
async function fetchDevices() {
  const btn = $("btnDevices");
  btn.disabled = true;
  btn.textContent = "登录中…";
  try {
    const r = await api("/api/mi/devices", {
      mi_user: $("mi_user").value.trim(),
      mi_pass: $("mi_pass").value,
    });
    if (!r.ok) {
      if (r.need_verify && r.verify_url) {
        $("miTip").innerHTML =
          `⚠️ ${r.error}<br>` +
          `👉 <a href="${r.verify_url}" target="_blank" style="color:#4f8cff">点这里打开小米安全验证页面</a>（在手机/浏览器中完成验证）<br>` +
          `完成后回到本页，再次点击「登录并获取音箱列表」即可`;
      } else {
        $("miTip").textContent = "❌ " + r.error;
      }
      return;
    }
    const sel = $("mi_did");
    sel.innerHTML = "";
    if (!r.devices.length) {
      sel.innerHTML = '<option value="">账号下没有音箱设备</option>';
      return;
    }
    for (const d of r.devices) {
      const opt = document.createElement("option");
      opt.value = d.deviceID;
      opt.textContent = `${d.name}（${d.hardware}）`;
      sel.appendChild(opt);
    }
    $("miTip").textContent = `✅ 找到 ${r.devices.length} 台设备，请选择要监听的音箱`;
  } finally {
    btn.disabled = false;
    btn.textContent = "登录并获取音箱列表";
  }
}

// ---------- MoonTV ----------
async function testMoonTV() {
  $("moonTestResult").textContent = "测试中…";
  const r = await api("/api/moontv/test", {
    url: $("moontv_url").value.trim(),
    username: $("moontv_user").value.trim(),
    password: $("moontv_pass").value,
    query: "测试",
  });
  if (r.ok) {
    $("moonTestResult").textContent = r.search_count !== undefined
      ? `✅ 登录成功，搜索到 ${r.search_count} 个结果`
      : "✅ 登录成功";
  } else {
    $("moonTestResult").textContent = "❌ " + (r.error || "失败");
  }
}

// ---------- 电视 ----------
async function scanTv() {
  $("scanResult").textContent = "扫描中（约6秒）…";
  const r = await api("/api/tv/scan", {});
  if (!r.ok) {
    $("scanResult").textContent = "❌ " + r.error;
    return;
  }
  const sel = $("tv_location");
  const cur = sel.value;
  sel.innerHTML = '<option value="">自动（局域网第一台电视）</option>';
  for (const d of r.devices) {
    const opt = document.createElement("option");
    opt.value = d.location;
    opt.textContent = d.name || d.location;
    sel.appendChild(opt);
  }
  sel.value = cur;
  $("scanResult").textContent = `发现 ${r.devices.length} 台设备`;
}

async function stopTv() {
  const loc = $("tv_location").value;
  if (!loc) { alert("请先扫描并选择一台电视"); return; }
  const r = await api("/api/tv/stop", { location: loc });
  if (!r.ok) alert("停止失败: " + r.error);
}

// ---------- 指令测试 ----------
async function testParse() {
  const text = $("parseText").value.trim();
  if (!text) return;
  const r = await api("/api/parse", { text });
  $("parseResult").textContent = r.matched
    ? `✅ 命中指令：${r.action}${r.keyword ? "，关键词：" + r.keyword : ""}`
    : "❌ 未识别为有效指令";
}

// ---------- 启动 ----------
$("btnSave").onclick = saveConfig;
$("btnDevices").onclick = fetchDevices;
$("btnMoonTest").onclick = testMoonTV;
$("btnScan").onclick = scanTv;
$("btnStopTv").onclick = stopTv;
$("btnParse").onclick = testParse;
$("parseText").addEventListener("keydown", (e) => e.key === "Enter" && testParse());

loadConfig().then(refreshStatus);
refreshLogs();
setInterval(refreshStatus, 3000);
setInterval(refreshLogs, 5000);
